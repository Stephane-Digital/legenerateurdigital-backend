# SB.3 B.4 — Isolated Billing Shield candidate, not release-ready

Base: dca585a928aa4c92ba96a50dfccb28db6b667f97 (historical PROD source).
Never deploy this branch until provider fixtures and migration are certified.
LGD_BILLING_SHIELD_MODE defaults to off (legacy behavior). isolated-v1 intercepts all three historical ingress paths before business mutations. It intentionally does not grant, renew, cancel or activate any account. Unknown mode blocks mutations. A 409 means review required and does not mean evidence was durably captured.
Foreign explicit scope -> ignored. Ambiguous scope or legitimate LGD events -> 409. This is containment, not a production-ready commercial flow.
No trust in free text or email, no new grants from this filter. In off mode historical behavior and risks remain.
Current catalogue is pinned to current audited SIO plan IDs and funnel step. STARTER and certification product IDs are not yet provisioned; their fixture IDs are invented only for tests.
The native V1 message shapes and signature must be confirmed from real redacted SIO logs; automation examples differ. An existing account's email or price is not proof of subscription identity. For real sales and cancellations, use the existing signed capture / reconciled billing processor on the Trial Shield TEST branch, with a durable identity link, actual paid period, verified cancellation effective date and idempotency before any rights mutation. Legacy pending_access commits mid-flow; do not add a superficial deduplication wrapper around it.
No webhook configuration changes, no payment, no deployment, no database migrations. Do not enable isolated-v1 on production: it would block legitimate sales and trial activation. Full non-regression requires actual historical fixtures, isolated integration tests and a controlled release decision.
Run python -m unittest discover -s tests -p test_lgd_billing_shield.py -v.
