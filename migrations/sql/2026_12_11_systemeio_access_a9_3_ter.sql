BEGIN;
CREATE TABLE public.lgd_sio_pending_grants (
    email_key TEXT PRIMARY KEY CHECK (email_key ~ '^[0-9a-f]{64}$'),
    event_id BIGINT NOT NULL UNIQUE REFERENCES public.lgd_sio_signed_events(id),
    subscription_id BIGINT NOT NULL UNIQUE,
    order_item_id BIGINT NOT NULL UNIQUE,
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL CHECK (period_end > period_start),
    reconciliation_ref TEXT NOT NULL,
    activated_user_id BIGINT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.lgd_activation_outbox (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    token_id BIGINT NOT NULL,
    token_digest TEXT NOT NULL UNIQUE CHECK (token_digest ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sending','sent','failed','obsolete')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    claimed_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    CHECK ((status='queued' AND claimed_at IS NULL AND finished_at IS NULL)
        OR (status='sending' AND claimed_at IS NOT NULL AND finished_at IS NULL)
        OR (status IN ('sent','failed','obsolete') AND finished_at IS NOT NULL))
);
CREATE INDEX lgd_activation_outbox_queue_idx ON public.lgd_activation_outbox(status,id);
CREATE INDEX lgd_activation_outbox_token_idx ON public.lgd_activation_outbox(token_id,id DESC);
REVOKE ALL ON public.lgd_sio_pending_grants,public.lgd_activation_outbox FROM PUBLIC;
COMMIT;
