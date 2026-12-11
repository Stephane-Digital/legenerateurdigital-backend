-- Internal reconciled billing only; apply after signed events in isolated DB.
BEGIN;
CREATE TABLE public.lgd_sio_subscription_bindings (
    user_id BIGINT PRIMARY KEY CHECK (user_id > 0),
    subscription_id BIGINT NOT NULL UNIQUE CHECK (subscription_id > 0),
    order_item_id BIGINT NOT NULL UNIQUE CHECK (order_item_id > 0),
    customer_id BIGINT NOT NULL CHECK (customer_id > 0),
    order_id BIGINT NOT NULL CHECK (order_id > 0),
    price_plan_id BIGINT NOT NULL CHECK (price_plan_id > 0),
    subject_key TEXT NOT NULL CHECK (subject_key ~ '^[0-9a-f]{64}$'),
    plan TEXT NOT NULL CHECK (plan IN ('essentiel','pro','ultime')),
    status TEXT NOT NULL CHECK (status IN ('active','canceled')),
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL CHECK (period_end > period_start),
    last_paid_at TIMESTAMPTZ NOT NULL,
    cancellation_event_id BIGINT UNIQUE REFERENCES public.lgd_sio_signed_events(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK ((status='canceled') = (cancellation_event_id IS NOT NULL))
);
CREATE TABLE public.lgd_sio_applied_payments (
    payment_id BIGINT PRIMARY KEY CHECK (payment_id > 0),
    event_id BIGINT NOT NULL UNIQUE REFERENCES public.lgd_sio_signed_events(id),
    user_id BIGINT NOT NULL REFERENCES public.lgd_sio_subscription_bindings(user_id),
    subscription_id BIGINT NOT NULL,
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL CHECK (period_end > period_start),
    paid_at TIMESTAMPTZ NOT NULL,
    plan TEXT NOT NULL CHECK (plan IN ('essentiel','pro','ultime')),
    outcome TEXT NOT NULL CHECK (outcome IN ('initial','baseline','renewal')),
    reconciliation_ref TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(user_id,period_start),
    UNIQUE(subscription_id,period_start)
);
CREATE TABLE public.lgd_sio_applied_cancellations (
    event_id BIGINT PRIMARY KEY REFERENCES public.lgd_sio_signed_events(id),
    user_id BIGINT NOT NULL REFERENCES public.lgd_sio_subscription_bindings(user_id),
    effective_at TIMESTAMPTZ NOT NULL,
    reconciliation_ref TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON public.lgd_sio_subscription_bindings, public.lgd_sio_applied_payments,
    public.lgd_sio_applied_cancellations FROM PUBLIC;
COMMIT;
