# FINAL PROD.2 — Native commercial authority accepted by owner (NO DEPLOY)

Parent `c6a32118c98e47c66231db50ea7ee1fabd03057e` (native proof adapter).
Production backend `clean-backend-prod` and previously certified release
`release/final-prod-1-bis` remain unchanged. Frontend stays `60950c9`.
The owner approved SIO as the commercial authority and Stripe as independent
supplemental control; PayPal continues through SIO, no direct card acceptance.

## Runtime (default off)

- Historic two LGD endpoints share existing authentication. With
  `LGD_SIO_NATIVE_COMMERCIAL_ENABLED=1`, **only** authenticated native SIO
  SALE_NEW + SUBSCRIPTION_PAYMENT_SUCCESSFUL authorize a paid plan. Separate
  secrets bind event categories. Old signed legacy commercial grants cannot
  bypass this policy; unsigned requests are still rejected. Trial auth and
  anti-abuse paths remain as in the BIS candidate.
- Strict LGD funnel/step, current exact IDs and full base 29/67/97 EUR with
  recorded tax, monthly recurring terms, Stripe/PayPal processor, customer,
  contact, normalized subject hash, order/item, stable subscription and payment
  IDs. Account-wide foreign scope ignored. Zero, discount, EUR1, multiple
  relevant items, ambiguous, stale and pre-cutover proofs do not grant rights.
- Additive migration creates two durable lifecycle tables and one independent
  Stripe observation table. Payment may precede sale; it waits for matched
  signed sale. Idempotency keyed by provider payment ID, order item and unique
  subscription binding, NOT HTTP delivery ID. Subject/item/subscription locks
  and existing receipt/binding + initial activation + quota updates are in
  the same transaction. No raw payload or plaintext email in the new journals.
  A changed fact for the same ID conflicts; no replay can mint another token.
- Initial payment calls the previously certified commercial transaction,
  preserves usage for existing accounts, and generates a new activation link
  only for a new account. Existing mail-after-commit workflow is unchanged;
  delivery failure still requires operator recovery (no durable email outbox).
- Native SALE_CANCELED (not cancellation request/unsigned automation/tag) is
  treated as terminal authority for the exact bound order. No signed effective
  cancel timestamp exists in the documented v1 body: use reception time, never
  the unsigned header timestamp. A cancellation before sale/payment is a
  tombstone; a cancellation of a superseded order cannot revoke newer rights.
  The actual timing of provider end-of-period cancellation vs immediate/refund
  must be attested before activation. A payment failure alone never resets quota
  or grants/revokes rights; wait for the definitive native lifecycle event.
- Monthly quota policy: from the first accepted paid occurrence UTC date,
  monthly anniversaries with month-end clamp; accept only the next contiguous
  full-price signed payment in its current monthly window and at least 27 UTC
  days after the previous accepted payment. This is a conservative LGD allowance
  policy, not a reconstruction of the provider's effective period. No backfill,
  cumulative credit, early or same-cycle reset; unusual or late/missed cycles
  require review. Quota reset only on the active same subscription/order and
  exact current base plan; preserves limits, effective override and current and
  historical daily use, resets canonical global and existing coach monthly
  counters under the canonical quota lock, records the previous monthly usage
  on the payment receipt. Pending/unactivated account renewal goes to review.
  No changes to quota constants, other buckets or Business data.
- Additional endpoint `/webhooks/systemeio/stripe-proof` (POST, disabled by
  default). Independent Stripe signed invoice observation: validates signature,
  mode and exact configured price allow-list, stores minimized event/invoice
  references and digest idempotently; no entitlement or quota writes, no external
  network from HTTP handler. This is *observation*, not proof of actual settled
  payment. The existing GET-only full Stripe proof adapter remains available
  for an independent private worker; automated worker/provider API retrieval
  and a real delivery are not certified. Stripe is not an entitlement dependency.

## Deployment configuration (do not enable yet)

`LGD_SIO_NATIVE_COMMERCIAL_ENABLED=0` and `LGD_NATIVE_PROOF_ENABLED=0` remain
safe defaults. Manual 7th additive migration `2026_12_22_native_commercial_lifecycle.sql`
only after exact PG18.7 certification and backup/restore check, never auto-DDL.
Retain tables on rollback. Use the exact six previous migrations and new one
on disposable PG first; do not reapply existing SQL blindly on live DB.

SIO destinations must be separate, same canonical LGD endpoint when approved:
- SALE_NEW V1 (unique `LGD_SIO_NATIVE_SECRET_SALE`)
- SUBSCRIPTION_PAYMENT_SUCCESSFUL V1 (`LGD_SIO_NATIVE_SECRET_PAYMENT`)
- SALE_CANCELED V1 (`LGD_SIO_NATIVE_SECRET_CANCEL`)
- CONTACT_OPT_IN V1 (`LGD_SIO_NATIVE_SECRET_TRIAL`)
- optional separate failure event secret, notification only.
Each secret minimum 32 bytes, never reuse or paste into chat. Native headers
are not signed; dedicated secrets must be tied to only the stated event.
No redirect of historical automations to a new route until replacement proven;
keep independent tags/emails/campaign actions. Legacy commercial grants rejected
in native mode. Existing shared multi-event destination must be migrated safely.
Exact catalog IDs 3309682/3309684/3309687, sale step 22927242, funnel 6294704;
trial scope exact per previous configuration. Set cutover UTC to actual agreed
instant; historical bindings can only be migrated after verified reconciliation.

Stripe additional destination selected only invoice.paid and
invoice.payment_succeeded, modern snapshot schema; same mode-specific account
and webhook secret as `LGD_NATIVE_PROOF_*` config. Actual commercial endpoint
URL to use only after explicitly approved deployment. No Stripe charge, refund,
subscription, API key or provider mutation created by this commit. Existing
Stripe and PayPal checkout flows unchanged.

## Certification status

In local workspace: 22 new pure native contract/cycle tests + previous 22 proof
adapter and 35 guard tests = 79 PASS. Python compilation of changed modules
PASS; no Docker, SQLAlchemy or PostgreSQL available here. Real transaction,
race, renewal and migration not claimed PASS. Targeted PG18.7 script
`scripts/certification/final_prod_2_native_pg.py`: 10 scenarios of actual updated
routes and database, signed fixture only, no live provider; import strict
previous local fixture guard, requires `LGD_NATIVE_LOCAL_DISPOSABLE=1`.
Use existing synthetic Docker harness with setup/native modes; no rebuild of
frontend and no repeated broad frontend or commercial test program needed.

Remaining before deployment: isolated PG run, actual signed SIO deliveries
including event semantics (especially cancellation), confirm no remaining
PayPal subscriptions or reconcile them, Stripe observation delivery, confirm
Render/Vercel live SHAs + backups and safe ingress rollback. No data restoration
or prod deployment until distinct approval. Review handling and email recovery
must be monitored; no automated operator queue/replay promised.
