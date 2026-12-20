# SB.3 B.9.5 A — Commercial ingress guards, TEST only

Baseline: B.9.3 commit `ea71152ed1320dd943f18db6a89f821f3750930d`.
Branch: `test/sb3-b9-5-a-commercial-guards`. No production deployment,
migration, webhook reconfiguration, payment, real provider event or database
connection is authorized by this change.

## Prior evidence and findings

- Screenshots supplied 2026-12-20 show one active Systeme.io native webhook
  with the sales and cancellations V1 events, pointing at the existing backend.
  Its subscription is account-wide; the observed Stripe connection and owner
  email do not establish TEST account linkage or payment mode.
- Legacy `/webhooks/systemeio` (with and without trailing slash): accepted
  unsigned automation messages, inferred trial/cancellation from free text,
  could provision activation tokens, deliver email, reset quotas and cancel
  by email. Payload logging preceded authorization.
- Alternate `/systeme-webhooks/events`: no signature or scope check, direct
  subscription application and tracking fallback; historical cancellation
  assigned the default plan and reset usage. Admin `/webhooks/systemeio/test`
  and direct legacy application helpers also had side effects.
- Native `/webhooks/systemeio/v2/{kind}`: optional bridge switch could
  bypass the pinned catalog. The existing native signed capture and separate
  B.9.2/B.9.3 certification runtime are distinct; neither is evidence of
  a genuine cross-provider payment.

## Candidate behavior

The new mandatory guard is pure classification, not authorization. Native
legacy POSTs require bounded JSON, unique signature headers, schema 1,
message ID, configured secret (at least 32 bytes), documented normalized
JSON HMAC-SHA256, strict constant-time verification. The shared legacy secret
does not authenticate the event header. Unsigned automation calls are refused;
malformed/foreign/ambiguous signed notices are ignored or rejected, without
falling through to activation, tracking, subscription, database or quota code.
There is no environment switch to restore the earlier legacy write path.
The admin diagnostic and direct legacy application helpers can classify only.

Pinned current subscription catalog:

| Plan | Systeme.io price plan ID | EUR cents |
| --- | ---: | ---: |
| Essentiel | 3309682 | 2900 |
| Pro | 3309684 | 6700 |
| Ultime | 3309687 | 9700 |

Expected commercial step 22927242, funnel 6294704 if carried in the body,
trial step 23758836. Only explicit event and scope fields are interpreted;
contradictory aliases, foreign plans/steps/funnels, unknown or incomplete
identities, multi-item or mixed trial/commerce envelopes, invalid types,
contradictory commercial terms and EUR 1 payments are not treated as LGD.
The scope gate is not proof of completeness or entitlement identity. Monetary
filter rejects a payment beneath list price: actual tax, proration, discounts,
renewals and refunds require authenticated invoice/reconciliation evidence
before authority can be designed. Payment notifications without a step are
at most REVIEW pending subscription binding. Each legacy response carries
`rights=disabled`; repeated notices have no business side effects.

Native V2 now requires the existing explicit `capture-v1` bridge mode and
exact current plan mapping for commercial notices before calling its signed
parser and receipt recorder. The same guard excludes known foreign or
contradictory commercial payloads; a matching event can only be captured.
Existing native trial source allowlist remains separate and unchanged.
Neither the B.9.2 capture nor B.9.3 reader is changed. Authenticated self-service
cancellation request remains unchanged (request acknowledgment is not authority).
The TEST business Dockerfile includes the new imports because the existing
authenticated cancellation route imports the legacy integration service.

## Verification and release gates

- In the development workspace: 29 targeted tests (including actual FastAPI
  legacy and V2 routes using dependency tripwires, synthetic signed payloads,
  simulated capture DB, no production configuration), plus 21 existing shield
  tests and 3 existing bridge tests. The latter use a stub SQLAlchemy `text`
  import, since SQLAlchemy/Docker are not available in this workspace.
- No Docker/PG18 run, genuine Stripe/SIO notification, or full regression
  suite on this new commit yet. Do not equate synthetic fixtures with actual
  provider delivery or previous certification of the baseline.
- Existing three repository Actions workflows are limited to other exact
  branches or manual dispatch. No workflow changed or dispatched.
- Before a controlled local certification, build all TEST and legacy images,
  repeat B.9.2 capture/B.9.3 restricted reader checks, exercise guard HTTP
  matrix against disposable PostgreSQL 18 with before/after snapshots of
  rights, activation and quota tables; verify complete LGD non-regression.
- **Never deploy this candidate to production as-is.** Quarantine deliberately
  interrupts legitimate legacy trial/sale/cancellation activation and
  tracking fallback. Establish a signed source per event type, provider
  identity and immutable payment/subscription binding, replay protection,
  transactional authority and a migration/rollback plan; verify actual
  Stripe mode/account and actual SIO payloads before enabling a real purchase.
  Existing production files, webhooks, automations, database and services
  must not be changed by this phase.

Provider documentation: https://developer.systeme.io/docs/webhooks and
https://developer.systeme.io/docs/webhooks-events .
