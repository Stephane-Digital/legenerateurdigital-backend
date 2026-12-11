-- A.9.3 A: signed capture only; no quota or account writes.
BEGIN;
CREATE TABLE public.lgd_sio_signed_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('trial','sale','payment','cancel','failure')),
    business_key TEXT NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN ('trial_candidate','sale_notice','payment_candidate','cancel_candidate','failure_notice')),
    subject_key TEXT NOT NULL CHECK (subject_key ~ '^[0-9a-f]{64}$'),
    customer_id BIGINT CHECK (customer_id > 0),
    contact_id BIGINT CHECK (contact_id > 0),
    order_id BIGINT CHECK (order_id > 0),
    order_item_id BIGINT CHECK (order_item_id > 0),
    price_plan_id BIGINT CHECK (price_plan_id > 0),
    plan TEXT CHECK (plan IN ('essentiel','pro','ultime')),
    subscription_id BIGINT CHECK (subscription_id > 0),
    payment_id BIGINT CHECK (payment_id > 0),
    paid_at TIMESTAMPTZ,
    amount_total BIGINT CHECK (amount_total > 0),
    message_id TEXT NOT NULL,
    body_digest TEXT NOT NULL CHECK (body_digest ~ '^[0-9a-f]{64}$'),
    captured_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(kind, business_key),
    UNIQUE(kind, message_id),
    UNIQUE(kind, body_digest),
    CHECK ((kind='payment' AND payment_id IS NOT NULL AND paid_at IS NOT NULL AND amount_total IS NOT NULL)
        OR (kind<>'payment' AND payment_id IS NULL AND paid_at IS NULL AND amount_total IS NULL)),
    CHECK ((kind='trial' AND disposition='trial_candidate') OR (kind='sale' AND disposition='sale_notice')
        OR (kind='payment' AND disposition='payment_candidate') OR (kind='cancel' AND disposition='cancel_candidate')
        OR (kind='failure' AND disposition='failure_notice'))
);
CREATE INDEX lgd_sio_signed_events_item_idx ON public.lgd_sio_signed_events(order_item_id);
CREATE INDEX lgd_sio_signed_events_subject_idx ON public.lgd_sio_signed_events(subject_key,captured_at DESC);
CREATE UNIQUE INDEX lgd_sio_signed_events_payment_idx ON public.lgd_sio_signed_events(payment_id) WHERE payment_id IS NOT NULL;
REVOKE ALL ON public.lgd_sio_signed_events FROM PUBLIC;
COMMIT;
