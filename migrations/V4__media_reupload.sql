-- Re-uploads from the phone, all in one go. A media file WhatsApp no longer serves (its link expired) can only come back
-- if the phone uploads it again (Baileys updateMediaMessage), and each request shows "Finished syncing" on the phone.
-- So background work never asks: it queues the message here, and the batch (python -m chat_archive.reupload, at night
-- or by hand) asks the phone for the queued files in quick succession, then stores the new link. Only a single request
-- of the API asks at once, at most CA_REUPLOAD_API_PER_HOUR an hour.
ALTER TABLE media
    ADD COLUMN reupload_wanted_at timestamptz,   -- link expired in a background download: queued for the batch
    ADD COLUMN reupload_at timestamptz,          -- last request sent to the phone
    ADD COLUMN reupload_error text,              -- last answer that was not a new link (never content)
    ADD COLUMN reupload_attempts smallint NOT NULL DEFAULT 0;
CREATE INDEX media_reupload_queue ON media (reupload_wanted_at) WHERE reupload_wanted_at IS NOT NULL;

-- every run that talked to the phone: the API's rate limit and the "already done tonight" of the batch come from here
CREATE TABLE reupload_run (
    id bigserial PRIMARY KEY,
    source text NOT NULL CHECK (source IN ('api', 'manual', 'nightly')),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    asked integer NOT NULL DEFAULT 0,
    ok integer NOT NULL DEFAULT 0,
    gone integer NOT NULL DEFAULT 0,
    failed integer NOT NULL DEFAULT 0,
    note text
);
CREATE INDEX reupload_run_source ON reupload_run (source, started_at);
