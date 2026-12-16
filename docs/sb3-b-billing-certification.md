# SB.3 B — Billing certification scope (draft, not deployed)

Base: 3b5450f53a992840501adbb69de3cd7d030959b8.
No changes to production, existing TEST branch, deployed runtime, quotas or customer data.
The offline parser returns candidate evidence only. No listener or persistent journal yet.

## Mandatory gates before purchase
- Inspect account-level native webhooks in Systeme.io Settings > Webhooks (not exposed by current MCP). Verify every destination and event scope. Legacy PROD cancellation can act by email; dedicated new email not associated with ANY production user or pending activation is mandatory but not sufficient alone. If account-wide events can hit unsafe legacy PROD routes, stop until isolation is proven.
- Confirm dedicated product, step, price ID, monthly EUR 1.00, no trial, no resources, no affiliate commission, no production automations. Keep checkout inaccessible until approval; unlisted is not private.
- Configure independent capture secret, never reuse PROD secret. No public receiver in this increment. Later use a narrowly scoped capture-only receiver, with persistent idempotency and separate storage; no bypass of existing TEST middleware. Validate SALE_NEW step and link order/item/customer/plan to payment before reconciliation.
- Stripe LIVE read-only: confirm merchant account, restrict permissions to relevant reads; no full secret in Render, no POST/DELETE. First discover via dashboard or restricted diagnostic, using processor transaction ID from SIO independently, then verify subscription, metadata systemeio_sid, invoice, charge, customer, exact cents and period. Metadata alone is not authority. Search can be delayed; missing/ambiguous results => review.
- Preserve existing Sandbox readers and commercial quota engine unchanged. No mapping of 1 EUR to a commercial plan. Future persistent journal must enforce unique SIO payment and Stripe invoice/charge/intent, reject conflicts, and remain incapable of granting production rights.
- Confirm cancellation and refund separately after approved purchase; do not assume refund cancels recurring subscription. Do not send live events into existing synthetic CI fixtures as authoritative evidence.

## Offline tests
From certified backend environment: python -m unittest discover -s tests -p test_billing_certification_scope.py -v
These are fixture tests, not provider or deployment certification.
