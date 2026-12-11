# TER.4.2 A.5 — Disposable email signal

Source: https://github.com/disposable-email-domains/disposable-email-domains
Pinned revision: b1f44bca6fa9770956651a68d6f55b8f05d1c45a
Original dataset Git blob: 84e0ff370e07cc09897739f0b8fc7c2f0309f3aa
License: CC0 1.0; original notice included next to the file.
Imported lines excluding comments and blank lines: 11098. Unique raw entries: 11098.

## Behavior
Local exact-domain lookup, cached per worker. No network calls, DNS lookups, API, new dependency or paid service. IDNA normalization, lowercase and DNS-label validation; no substring, wildcard, or implicit parent-domain matching. A listed subdomain is recognized exactly; a newly generated unlisted subdomain is not necessarily detected. The local allowlist takes precedence and is intended for ordinary providers and privacy relays, not proof of identity. Unknown domains are not presumed fraudulent. No Gmail alias rewriting or modification of actual account identity.

The service runs only within the existing opt-in Trial Shield observation path after valid new trial authorization. Persist only a fixed reason code in existing reason_codes JSONB. No domain/address is added in clear text. Existing IP pseudonyms and atomic observation remain unchanged. No score, refusal, payment restriction, cookie, or SMS. A missing or invalid dataset is explicitly unavailable rather than a disposable match. Mode off remains off.

## Maintenance
Review the upstream diff and license manually before replacing the pinned data; re-run tests, inspect allowlist conflicts and deploy to staging. No remote refresh at runtime; restart workers on a reviewed data update. New or recycled domains can produce missed detections or false positives. Do not equate privacy aliases or a disposable-domain hit with proof of abuse. A.6 must decide how to combine evidence and A.7 must provide review.

No new database migration: A.3 reason_codes and A.4 IP columns are prerequisites. Do not migrate production. Run:
python -m unittest discover -s tests -p 'test_trial_shield*.py'
