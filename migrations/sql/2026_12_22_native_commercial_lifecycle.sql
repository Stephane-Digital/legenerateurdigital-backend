-- FINAL PROD.2: additive only, opt-in manual migration after disposable PG18 check.
BEGIN;
CREATE TABLE public.lgd_sio_native_orders (
    item_id BIGINT PRIMARY KEY CHECK (item_id>0),
    order_id BIGINT NOT NULL CHECK (order_id>0),
    customer_id BIGINT NOT NULL CHECK (customer_id>0),
    contact_id BIGINT NOT NULL CHECK (contact_id>0),
    subject_key TEXT NOT NULL CHECK (subject_key ~ '^[0-9a-f]{64}$'),
    processor TEXT NOT NULL CHECK (processor IN ('stripe','paypal')),
    price_id BIGINT NOT NULL CHECK (price_id IN (3309682,3309684,3309687)),
    plan TEXT NOT NULL CHECK (plan IN ('essentiel','pro','ultime')),
    amount BIGINT NOT NULL CHECK (amount IN (2900,6700,9700)),
    order_created_at TIMESTAMPTZ NOT NULL,
    item_created_at TIMESTAMPTZ NOT NULL CHECK (item_created_at>=order_created_at),
    sale_seen BOOLEAN NOT NULL DEFAULT FALSE,
    state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','active','canceled','review')),
    subscription_id BIGINT UNIQUE CHECK (subscription_id>0),
    first_payment_id BIGINT UNIQUE CHECK (first_payment_id>0),
    first_paid_at TIMESTAMPTZ,
    last_paid_at TIMESTAMPTZ,
    cycle_index INTEGER NOT NULL DEFAULT 0 CHECK (cycle_index>=0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((first_payment_id IS NULL AND first_paid_at IS NULL AND last_paid_at IS NULL AND subscription_id IS NULL)
        OR (first_payment_id IS NOT NULL AND first_paid_at IS NOT NULL AND last_paid_at IS NOT NULL AND last_paid_at>=first_paid_at AND subscription_id IS NOT NULL)),
    CHECK (state<>'active' OR (sale_seen AND first_payment_id IS NOT NULL)),
    CHECK ((price_id=3309682 AND plan='essentiel' AND amount=2900)
        OR (price_id=3309684 AND plan='pro' AND amount=6700)
        OR (price_id=3309687 AND plan='ultime' AND amount=9700))
);
CREATE TABLE public.lgd_sio_native_payments (
    payment_id BIGINT PRIMARY KEY CHECK (payment_id>0),
    item_id BIGINT NOT NULL CHECK (item_id>0),
    order_id BIGINT NOT NULL CHECK (order_id>0),
    customer_id BIGINT NOT NULL CHECK (customer_id>0),
    contact_id BIGINT NOT NULL CHECK (contact_id>0),
    subject_key TEXT NOT NULL CHECK (subject_key ~ '^[0-9a-f]{64}$'),
    processor TEXT NOT NULL CHECK (processor IN ('stripe','paypal')),
    price_id BIGINT NOT NULL CHECK (price_id IN (3309682,3309684,3309687)),
    plan TEXT NOT NULL CHECK (plan IN ('essentiel','pro','ultime')),
    amount BIGINT NOT NULL CHECK (amount IN (2900,6700,9700)),
    subscription_id BIGINT NOT NULL CHECK (subscription_id>0),
    tax BIGINT NOT NULL CHECK (tax>=0),
    total BIGINT NOT NULL CHECK (total=amount+tax),
    paid_at TIMESTAMPTZ NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','initial_applied','renewal_applied','review')),
    prior_global_used BIGINT CHECK (prior_global_used>=0),
    prior_coach_used BIGINT CHECK (prior_coach_used>=0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (state<>'renewal_applied' OR prior_global_used IS NOT NULL),
    CHECK ((price_id=3309682 AND plan='essentiel' AND amount=2900)
        OR (price_id=3309684 AND plan='pro' AND amount=6700)
        OR (price_id=3309687 AND plan='ultime' AND amount=9700))
);
-- No FK from payment to order: provider deliveries can arrive out of order.
CREATE INDEX lgd_sio_native_payments_item_idx ON public.lgd_sio_native_payments(item_id,state,paid_at);
CREATE TABLE public.lgd_native_stripe_observations (
    event_id TEXT PRIMARY KEY CHECK (event_id ~ '^evt_[A-Za-z0-9_]{1,128}$'),
    invoice_id TEXT NOT NULL CHECK (invoice_id ~ '^in_[A-Za-z0-9_]{1,128}$'),
    event_type TEXT NOT NULL CHECK (event_type IN ('invoice.paid','invoice.payment_succeeded')),
    price_id TEXT NOT NULL CHECK (price_id ~ '^price_[A-Za-z0-9_]{1,128}$'),
    sio_plan_id BIGINT NOT NULL CHECK (sio_plan_id IN (3309682,3309684,3309687)),
    livemode BOOLEAN NOT NULL,
    fingerprint TEXT NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
REVOKE ALL ON public.lgd_sio_native_orders,public.lgd_sio_native_payments,public.lgd_native_stripe_observations FROM PUBLIC;
COMMIT;
