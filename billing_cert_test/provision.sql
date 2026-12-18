-- Run ONCE as dedicated TEST database owner, not the capture role.
-- Never run against LGD business database; requires pre-created restricted role.
BEGIN;
DO $$
DECLARE runtime_role text;
BEGIN
    IF current_setting('server_version_num')::integer NOT BETWEEN 180000 AND 189999 THEN
        RAISE EXCEPTION 'PostgreSQL 18 required';
    END IF;
    IF current_database() = 'lgd_billing_certification_test' THEN
        runtime_role := 'lgd_billing_cert_test';
    ELSIF current_database() = 'lgd_billing_certification_ci' THEN
        runtime_role := 'lgd_billing_cert_ci';
    ELSE
        RAISE EXCEPTION 'Dedicated TEST database required';
    END IF;
    IF current_user = runtime_role OR session_user = runtime_role THEN
        RAISE EXCEPTION 'Provision as separate TEST database owner';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=runtime_role
                   AND rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb
                   OR rolreplication OR rolbypassrls)) THEN
        RAISE EXCEPTION 'Restricted TEST capture role required';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
               ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema')
               AND left(n.nspname,3) <> 'pg_' AND c.relkind IN ('r','p','v','m','S','f')) THEN
        RAISE EXCEPTION 'Expected an empty, dedicated TEST database';
    END IF;
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC',current_database());
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM %I',current_database(),runtime_role);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I',current_database(),runtime_role);
    REVOKE CREATE ON SCHEMA public FROM PUBLIC;
    EXECUTE format('REVOKE ALL ON SCHEMA public FROM %I',runtime_role);
END $$;
CREATE SCHEMA lgd_b9_capture;
REVOKE ALL ON SCHEMA lgd_b9_capture FROM PUBLIC;
CREATE TABLE lgd_b9_capture.manifest (
    version text PRIMARY KEY CHECK (version='sb3-b9-2-v1')
);
INSERT INTO lgd_b9_capture.manifest VALUES ('sb3-b9-2-v1');
CREATE TABLE lgd_b9_capture.receipts (
    run_id text NOT NULL CHECK (run_id ~ '^[a-f0-9]{32}$'),
    kind text NOT NULL CHECK (kind IN ('sale','payment','failure','cancel')),
    business_key text NOT NULL CHECK (length(business_key) BETWEEN 1 AND 100),
    message_id text NOT NULL CHECK (message_id ~ '^[A-Za-z0-9_-]{1,100}$'),
    body_digest text NOT NULL CHECK (body_digest ~ '^[a-f0-9]{64}$'),
    customer_id bigint NOT NULL CHECK (customer_id>0),
    contact_id bigint NOT NULL CHECK (contact_id>0),
    order_id bigint NOT NULL CHECK (order_id>0),
    order_item_id bigint NOT NULL CHECK (order_item_id>0),
    price_plan_id bigint NOT NULL CHECK (price_plan_id>0),
    subscription_id bigint CHECK (subscription_id>0),
    payment_id bigint CHECK (payment_id>0),
    paid_at timestamptz,
    amount_net integer,
    amount_tax integer,
    amount_total integer,
    captured_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id,kind,business_key),
    UNIQUE (run_id,kind,message_id),
    UNIQUE (run_id,kind,body_digest),
    CHECK ((kind IN ('payment','failure')) = (subscription_id IS NOT NULL)),
    CHECK ((kind='payment' AND payment_id IS NOT NULL AND paid_at IS NOT NULL
            AND amount_net IS NOT NULL AND amount_tax IS NOT NULL AND amount_total IS NOT NULL
            AND amount_net=100 AND amount_tax=0 AND amount_total=100)
          OR (kind<>'payment' AND payment_id IS NULL AND paid_at IS NULL
              AND amount_net IS NULL AND amount_tax IS NULL AND amount_total IS NULL))
);
CREATE UNIQUE INDEX one_sale_per_run ON lgd_b9_capture.receipts (run_id) WHERE kind='sale';
CREATE UNIQUE INDEX unique_payment ON lgd_b9_capture.receipts (payment_id) WHERE payment_id IS NOT NULL;
REVOKE ALL ON ALL TABLES IN SCHEMA lgd_b9_capture FROM PUBLIC;
DO $$
DECLARE runtime_role text;
BEGIN
    runtime_role := CASE WHEN current_database()='lgd_billing_certification_test'
                         THEN 'lgd_billing_cert_test' ELSE 'lgd_billing_cert_ci' END;
    EXECUTE format('GRANT USAGE ON SCHEMA lgd_b9_capture TO %I',runtime_role);
    EXECUTE format('GRANT SELECT ON lgd_b9_capture.manifest TO %I',runtime_role);
    EXECUTE format('GRANT SELECT, INSERT ON lgd_b9_capture.receipts TO %I',runtime_role);
END $$;
COMMIT;
