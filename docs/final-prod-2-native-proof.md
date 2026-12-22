# FINAL PROD.2 — Adapter for native commercial proofs (NO DEPLOY)

Backend candidate parent: `c8d6070c0b73f229b5a796b657483aa317791c9a`.
No changes to the previously certified release branch or frontend. The new
module is not imported by the deployed application and is OFF by default.
No provider writes, SQL, mail, quota, entitlement, or business asset effects.

## Observations on 22 Dec 2026 (authenticated read only)

- Stripe account LE GÉNÉRATEUR DIGITAL is live; LGD TEST remains separate.
  The four subscriptions in the complete LIVE list were canceled, none
  matched the three current LGD plans. All four carried `systemeio_sid`
  metadata. This is actual evidence of a subscription-level identifier on
  Stripe, not a proof of an immutable order/payment association for a new LGD sale.
- Six active Stripe EUR monthly prices have exactly the corresponding
  `sio-price-plan-id` metadata for the current three Systeme.io prices:

| Systeme.io plan | Base cents | Stripe price IDs |
|---|---:|---|
| 3309682 | 2900 | `price_1Uo9GqJ2CYLt6YJqwi2of2Zc`, `price_1TkO59J2CYLt6YJqCzutFTsw` |
| 3309684 | 6700 | `price_1Uo9GrJ2CYLt6YJqosdtb8nq`, `price_1TkO6KJ2CYLt6YJqOEcDsrF5` |
| 3309687 | 9700 | `price_1Uo9GrJ2CYLt6YJqzIHoNLQA`, `price_1TkO79J2CYLt6YJqBKluTPb9` |

  Other prices at the same amounts had different metadata. They are not LGD
  proof. The actual live map must be held in trusted worker config, reattested
  before cutover, never accepted from a webhook body. The conventional Stripe
  webhook endpoint list contained one enabled unrelated dispute destination;
  it is unchanged. This inventory does not rule out Connect/v2 destinations.
- Systeme.io checkout methods `stripe:card` and `paypal-rest` restored and the
  user confirmed the checkout renders. No test charge or purchase was made.

## New component

`services/commercial_native_proof.py` uses the existing certified native SIO
signature guard, enforces separate sale/payment event secrets, and checks
SALE_NEW and SUBSCRIPTION_PAYMENT_SUCCESSFUL against the exact LGD funnel/step,
customer/contact, order/item, current plan, subscription, payment, EUR amount,
recurrence, and payment date. A tax amount matching the paid total is allowed;
remises, multiproduct, limited subscriptions and other scopes go to review.
It checks Stripe's v1 signature on exact raw bytes and its timestamp, then
uses a bounded restricted-key GET-only client against `api.stripe.com` to
independently retrieve account, event, invoice, subscription, invoice payment,
PaymentIntent and charge. The provider account, live/test mode, exact six
allowlisted price references, SIO plan metadata, SID on subscription and
invoice snapshot, customer, payment graph, net/paid amount, refund/dispute state
and period are checked. Out-of-band payments and partial or ambiguous payment
collections do not qualify. The stricter invoice shape is based on the modern
Stripe snapshot API and may reject real supported situations; never weaken it
ad hoc. Provider API version 2026-11-18.endive is inherited from the earlier B9.3
reader; actual delivery and runtime API compatibility remain untested.

The `verify_native_proofs` orchestration returns only fixed, minimized REVIEW
facts; no raw identifiers, PII, rendered payment credentials or signed LGD
command. No entitlement authority is derived from metadata, email, amount,
proximity of dates, or provider notifications with no exact link. Even a
fully consistent graph returns `provider_payment_link_unproven` until the
immutable mapping SIO `payment.id` -> Stripe payment/invoice ID is confirmed,
or a distinct commercial authority policy is explicitly agreed. Provider
metadata is mutable and historical presence does not establish that mapping.
PayPal is explicitly excluded from the Stripe proof path, not assumed safe.

Config for the future private worker (do not enter in Render production today):
`LGD_NATIVE_PROOF_ENABLED` (default off), `LGD_NATIVE_PROOF_MODE`,
`LGD_NATIVE_PROOF_STRIPE_ACCOUNT`, `LGD_NATIVE_PROOF_STRIPE_PRICE_MAP` (JSON exact
price ID -> SIO integer ID), `LGD_NATIVE_PROOF_STRIPE_READ_KEY` (restricted and
mode-specific), `LGD_NATIVE_PROOF_STRIPE_WEBHOOK_SECRET`, existing independent
`LGD_SIO_NATIVE_SECRET_SALE` and `LGD_SIO_NATIVE_SECRET_PAYMENT`.
Never paste key values in chat or commit them. No receiver deployed, no URL to
register, no journal or queue activated. These functions are a component for an
event worker, not a durable runtime, not an operator tool or public endpoint.

## Validation and open blockers

22 new focused unittest tests passed locally in Python 3.12 with synthetic
signed payloads and in-memory mocked provider reads. The existing 35 native
commercial guard tests passed unchanged. Not a complete Docker/PG18 or real
provider event delivery certification. No actual provider API key used by the
new code. The Stripe implementation planner returned INVALID_ARGUMENT for the
existing external checkout scenario; guidance verified from the official event
and signature documentation instead.

Remaining path: exact immutable SIO payment -> Stripe invoice/payment proof,
PayPal authoritative policy/proof, actual signed delivery, durable inbox and
outbox, binding and cycle continuity, controlled deployment and backup. The
current candidate cannot process new unsigned legacy automation traffic.
A possible shorter route is to treat SIO's signed completed-payment event
as the commercial authority for both payment processors, with independent
Stripe graph verification as an additional guard, not as the sole authority.
This changes the proof policy and requires explicit owner approval, implementation
of the durable idempotent native lifecycle, and a targeted acceptance test.
No PROD deployment at this stage.

Provider documentation:
- https://developer.systeme.io/docs/webhooks
- https://developer.systeme.io/docs/webhooks-events-new-sale
- https://developer.systeme.io/docs/subscription_payment_successful
- https://docs.stripe.com/events/manage-webhook-endpoints
- https://docs.stripe.com/api/invoice-payment/object
