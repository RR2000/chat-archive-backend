-- The text of a media message, so a message list reads as text everywhere: the transcript of a voice note or another
-- audio (Whisper), the description of an image (the vision model), both made through the AI gateway of ferraglia by
-- the worker chat_archive.mediatext. One column for both, with its kind: a reader wants "the text of this media"
-- whatever it is, and search covers both. The media itself is never stored by this (only the text).
ALTER TABLE media RENAME COLUMN transcript TO text;
ALTER TABLE media RENAME COLUMN transcript_at TO text_at;
ALTER TABLE media
    ADD COLUMN text_kind text CHECK (text_kind IN ('transcript', 'description')),
    ADD COLUMN text_language text,             -- as the model reports it (Whisper: "italian"); descriptions: "it"
    ADD COLUMN text_model text,                -- model name at the gateway (whisper, qwen-9b, ...)
    ADD COLUMN text_error text,                -- last error code of the worker (never content)
    ADD COLUMN text_attempts smallint NOT NULL DEFAULT 0,
    ADD COLUMN text_next_at timestamptz,       -- after an error: not before this time
    ADD COLUMN tsv tsvector GENERATED ALWAYS AS (to_tsvector('italian', coalesce(text, ''))) STORED;
CREATE INDEX media_tsv ON media USING gin (tsv);
-- the queue of the worker: media without text yet
CREATE INDEX media_text_todo ON media (kind) WHERE text IS NULL;
