-- Bot conversation memory: the last ~10 turns per chat, kept for 24 hours.
CREATE TABLE chat_turn (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    chat_id bigint NOT NULL,
    role text NOT NULL,
    content text NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE INDEX chat_turn_chat_id_index ON chat_turn (chat_id);
