-- A transcript to be made again (python -m chat_archive.mediatext redo --days N, e.g. after new names for Whisper):
-- the worker takes it after the media without text, and the old text stays readable until the new one replaces it.
ALTER TABLE media ADD COLUMN text_redo boolean NOT NULL DEFAULT false;
CREATE INDEX media_text_redo ON media (kind) WHERE text_redo;
