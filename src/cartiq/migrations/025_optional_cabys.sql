-- Invoices issued before CABYS existed (2020, schema v4.3) carry no CABYS code.
ALTER TABLE invoice_line ALTER COLUMN cabys_code DROP NOT NULL;
