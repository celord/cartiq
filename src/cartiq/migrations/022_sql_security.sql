-- The escape hatch assumes this role only inside a read-only transaction.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cartiq_sql_reader') THEN
        CREATE ROLE cartiq_sql_reader NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cartiq_sql_reader'
               AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls))
       OR EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
                  WHERE r.rolname = 'cartiq_sql_reader') THEN
        RAISE EXCEPTION 'cartiq_sql_reader has unsafe privileges';
    END IF;
    EXECUTE format('GRANT cartiq_sql_reader TO %I', current_user);
END $$;

GRANT USAGE ON SCHEMA public TO cartiq_sql_reader;
GRANT SELECT ON invoice, invoice_line, product_match, store, catalog_product, cabys_category TO cartiq_sql_reader;

ALTER TABLE invoice ENABLE ROW LEVEL SECURITY;
ALTER TABLE invoice_line ENABLE ROW LEVEL SECURITY;
ALTER TABLE product_match ENABLE ROW LEVEL SECURITY;

CREATE POLICY sql_reader_invoice ON invoice FOR SELECT TO cartiq_sql_reader
    USING (owner = current_setting('cartiq.owner', true));
-- These EXISTS subqueries rely on invoice RLS filtering the referenced rows.
CREATE POLICY sql_reader_line ON invoice_line FOR SELECT TO cartiq_sql_reader
    USING (EXISTS (SELECT 1 FROM invoice i WHERE i.id = invoice_line.invoice_id));
CREATE POLICY sql_reader_match ON product_match FOR SELECT TO cartiq_sql_reader
    USING (EXISTS (SELECT 1 FROM invoice i WHERE i.id = product_match.invoice_id));
