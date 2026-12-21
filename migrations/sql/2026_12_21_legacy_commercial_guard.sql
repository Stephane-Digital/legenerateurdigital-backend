-- FINAL PROD.1 BIS: manual additive migration; disposable DB before rollout.
BEGIN;
CREATE TABLE public.lgd_commercial_receipts (
    event_key TEXT PRIMARY KEY CHECK (event_key ~ '^[0-9a-f]{64}$'),
    fingerprint TEXT NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    subject_key TEXT NOT NULL CHECK (subject_key ~ '^[0-9a-f]{64}$'),
    business_key TEXT NOT NULL CHECK (business_key ~ '^[0-9a-f]{64}$'),
    kind TEXT NOT NULL CHECK (kind IN ('trial','sale','cancel')),
    occurred_at TIMESTAMPTZ NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'pending'
      CHECK (disposition IN ('pending','ignored','review','trial_pending','paid_pending','success_existing_user','canceled')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX lgd_commercial_receipts_subject_time_idx ON public.lgd_commercial_receipts(subject_key, occurred_at);
CREATE INDEX lgd_commercial_receipts_business_kind_idx ON public.lgd_commercial_receipts(business_key, kind);
CREATE TABLE public.lgd_commercial_bindings (
    subject_key TEXT PRIMARY KEY CHECK (subject_key ~ '^[0-9a-f]{64}$'),
    business_key TEXT NOT NULL UNIQUE CHECK (business_key ~ '^[0-9a-f]{64}$'),
    plan TEXT NOT NULL CHECK (plan IN ('essentiel','pro','ultime')),
    state TEXT NOT NULL CHECK (state IN ('active','canceled')),
    occurred_at TIMESTAMPTZ NOT NULL
);
REVOKE ALL ON public.lgd_commercial_receipts, public.lgd_commercial_bindings FROM PUBLIC;
COMMIT;
