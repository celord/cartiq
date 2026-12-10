-- Notas de Crédito (ADR-0003, issue #47). A credit note is an invoice row with
-- document_type 'NotaCreditoElectronica'. Everything here is keyed by Clave so
-- it survives re-ingesting either document; credits.recompute() rebuilds the
-- allocation tables on every ingest.

-- A credit note's InformacionReferencia entries; invoice_clave is the linked
-- invoice (NULL while unlinked).
CREATE TABLE credit_reference (
    credit_clave text NOT NULL REFERENCES invoice(clave) ON DELETE CASCADE,
    position integer NOT NULL,
    numero text NOT NULL,
    document_type text,
    issued_at text,
    code text,
    reason text,
    invoice_clave text,
    PRIMARY KEY (credit_clave, position)
);

-- Allocation state per credit note: held (unlinked or currency mismatch, with
-- the reason) and the excess beyond every cap.
CREATE TABLE credit_note (
    clave text PRIMARY KEY REFERENCES invoice(clave) ON DELETE CASCADE,
    held_reason text,
    excess numeric NOT NULL DEFAULT 0
);

-- Credit allocated to an Invoice Line; invoice_line NULL is an Unallocated
-- credit on the invoice.
CREATE TABLE line_credit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    credit_clave text NOT NULL REFERENCES invoice(clave) ON DELETE CASCADE,
    credit_line integer NOT NULL,
    invoice_clave text NOT NULL REFERENCES invoice(clave) ON DELETE CASCADE,
    invoice_line integer,
    amount numeric NOT NULL CHECK (amount > 0)
);
CREATE INDEX line_credit_invoice_idx ON line_credit (invoice_clave, invoice_line);
CREATE INDEX line_credit_credit_idx ON line_credit (credit_clave);

-- run_sql: the reader never sees credit-note rows in invoice (and so, through
-- the EXISTS policies, in invoice_line), but reads the credits allocated to
-- its own invoices. Its raw sums are therefore gross (README).
ALTER POLICY sql_reader_invoice ON invoice
    USING (owner = current_setting('cartiq.owner', true)
        AND document_type <> 'NotaCreditoElectronica');
GRANT SELECT ON line_credit TO cartiq_sql_reader;
ALTER TABLE line_credit ENABLE ROW LEVEL SECURITY;
CREATE POLICY sql_reader_line_credit ON line_credit FOR SELECT TO cartiq_sql_reader
    USING (EXISTS (SELECT 1 FROM invoice i WHERE i.clave = line_credit.invoice_clave));
