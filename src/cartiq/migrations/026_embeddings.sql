-- Semantic search over Catalog Products (Phase 2).
-- qwen/qwen3-embedding-8b returns 4096 dims, but pgvector's HNSW index caps
-- halfvec at 4000 dims. The model is Matryoshka-trained, so the stored vector
-- is its first 2048 dims, re-normalized. Invoice Line descriptions are not
-- stored: a search embeds the query text and reaches lines through
-- product_match, scoped by invoice.owner.
CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE catalog_product ADD COLUMN embedding halfvec(2048);

CREATE INDEX catalog_product_embedding_idx
    ON catalog_product USING hnsw (embedding halfvec_cosine_ops);
