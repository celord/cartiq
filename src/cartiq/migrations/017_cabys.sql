CREATE TABLE cabys_category (
    code text PRIMARY KEY,
    description text NOT NULL,
    tax numeric,
    parent_code text REFERENCES cabys_category(code),
    retired boolean NOT NULL DEFAULT false
);

CREATE INDEX cabys_category_parent_code_index ON cabys_category (parent_code);

CREATE TABLE cabys_version (
    id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    sha256 text NOT NULL,
    last_modified text,
    size_bytes bigint NOT NULL,
    loaded_at timestamptz NOT NULL
);

CREATE TABLE cabys_health (
    id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    ok boolean NOT NULL,
    problem text,
    source_url text NOT NULL,
    checked_at timestamptz NOT NULL
);

ALTER TABLE invoice_line ADD COLUMN cabys_unknown boolean NOT NULL DEFAULT false;
