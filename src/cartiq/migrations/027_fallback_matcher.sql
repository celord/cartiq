-- Weekly retry clock for the text/LLM fallback matcher (issue #34).
ALTER TABLE invoice_line ADD COLUMN fallback_attempted_at timestamptz;
