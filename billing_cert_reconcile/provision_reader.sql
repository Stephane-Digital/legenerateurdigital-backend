-- OPTIONAL B.9.4 manual-only provisioning, NOT executed by B.9.3.
-- Owner must create a dedicated LOGIN NOINHERIT NOSUPERUSER NOCREATEDB
-- NOCREATEROLE NOREPLICATION NOBYPASSRLS role first; no reused credentials.
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'lgd_billing_certification_test'
       OR current_setting('server_version_num')::integer NOT BETWEEN 180000 AND 189999
       OR current_user IN ('lgd_billing_cert_read','lgd_billing_cert_test')
       OR session_user IN ('lgd_billing_cert_read','lgd_billing_cert_test') THEN
        RAISE EXCEPTION 'Dedicated TEST owner required';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname='lgd_billing_cert_read'
        AND rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolinherit OR rolreplication OR rolbypassrls))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members WHERE member=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='lgd_billing_cert_read')) THEN
        RAISE EXCEPTION 'Dedicated read-only role required';
    END IF;
    IF (SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND left(n.nspname,3)<>'pg_'
        AND c.relkind IN ('r','p','v','m','S','f'))<>2
       OR (SELECT array_agg(version) FROM lgd_b9_capture.manifest) IS DISTINCT FROM ARRAY['sb3-b9-2-v1']::text[] THEN
        RAISE EXCEPTION 'Dedicated B9.2 journal required';
    END IF;
    IF pg_catalog.has_database_privilege('lgd_billing_cert_read',current_database(),'CREATE,TEMP')
       OR pg_catalog.has_schema_privilege('lgd_billing_cert_read','public','CREATE')
       OR pg_catalog.has_schema_privilege('lgd_billing_cert_read','lgd_b9_capture','CREATE')
       OR pg_catalog.has_table_privilege('lgd_billing_cert_read','lgd_b9_capture.manifest','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
       OR pg_catalog.has_table_privilege('lgd_billing_cert_read','lgd_b9_capture.receipts','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES') THEN
        RAISE EXCEPTION 'Reader already has forbidden privileges';
    END IF;
END $$;
GRANT CONNECT ON DATABASE lgd_billing_certification_test TO lgd_billing_cert_read;
GRANT USAGE ON SCHEMA lgd_b9_capture TO lgd_billing_cert_read;
GRANT SELECT ON lgd_b9_capture.manifest,lgd_b9_capture.receipts TO lgd_billing_cert_read;
COMMIT;
