-- chat-archive: the WhatsApp archive of one account (Raoul's), filled by the linked device (live and history sync)
-- and by the one-off import of the old Home Assistant add-on archive.
--
-- Jids: WhatsApp addresses a person either by phone number (<digits>@s.whatsapp.net, "pn") or by a LID
-- (<digits>@lid, a per-account alias). The same person can show up under both. jid_alias maps lid -> pn as soon as
-- any source tells us (message keys with *Alt fields, Baileys lid-mapping events, history sync, contacts); every
-- table below stores the canonical jid (pn when known, else the lid) and the raw one as received, so a mapping learnt
-- later re-keys the rows (store.learn_aliases) and one person stays one conversation.

CREATE TABLE account (
    id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    me_pn text,
    me_lid text,
    -- linked device state: unknown, waiting_qr, open, closed, logged_out
    device_state text NOT NULL DEFAULT 'unknown',
    device_state_at timestamptz,
    device_seen_at timestamptz,
    -- last time the logout alert was sent (one alert per logout)
    alert_sent_at timestamptz
);
INSERT INTO account (id) VALUES (1);

CREATE TABLE jid_alias (
    lid text PRIMARY KEY,
    pn text NOT NULL,
    -- key_alt, lid_mapping, history_mapping, contact, import
    source text NOT NULL,
    learned_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX jid_alias_pn ON jid_alias (pn);

CREATE TABLE chat (
    jid text PRIMARY KEY,                -- canonical
    kind text NOT NULL CHECK (kind IN ('direct', 'group', 'broadcast', 'newsletter', 'other')),
    name text,
    message_count integer NOT NULL DEFAULT 0,
    first_ts timestamptz,
    last_ts timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chat_last_ts ON chat (last_ts DESC NULLS LAST);

-- one row per raw jid, as WhatsApp sent it (a person can have a pn row and a lid row: see contact_view)
CREATE TABLE contact (
    jid text PRIMARY KEY,
    name text,
    notify text,
    verified_name text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE message (
    id bigserial PRIMARY KEY,
    chat_jid text NOT NULL,              -- canonical
    raw_chat_jid text NOT NULL,          -- key.remoteJid as received
    wa_id text NOT NULL,                 -- key.id
    from_me boolean NOT NULL,
    sender_jid text,                     -- canonical; own messages: the account's pn
    raw_sender_jid text,
    push_name text,
    ts timestamptz,
    type text,
    body text,
    -- history, live, append, import
    source text NOT NULL,
    -- the whole WAMessage (Baileys BufferJSON form): re-processing, media download on demand
    raw jsonb NOT NULL,
    inserted_at timestamptz NOT NULL DEFAULT now(),
    tsv tsvector GENERATED ALWAYS AS (to_tsvector('italian', coalesce(body, ''))) STORED,
    UNIQUE (chat_jid, wa_id, from_me)
);
CREATE INDEX message_chat_ts ON message (chat_jid, ts DESC);
CREATE INDEX message_raw_chat ON message (raw_chat_jid);
CREATE INDEX message_sender ON message (sender_jid);
CREATE INDEX message_tsv ON message USING gin (tsv);

-- media of a message: the reference WhatsApp needs to download and decrypt it later (on demand only), and where the
-- decrypted copy is stored once fetched. Voice notes: no transcription for now, transcript filled on request.
CREATE TABLE media (
    message_id bigint PRIMARY KEY REFERENCES message (id) ON DELETE CASCADE,
    kind text NOT NULL,                  -- image, audio, video, document, sticker
    mime text,
    size bigint,
    seconds integer,
    ptt boolean NOT NULL DEFAULT false,  -- voice note
    file_name text,
    media_key text,                      -- base64
    direct_path text,
    url text,
    file_sha256 text,                    -- base64, of the plain file
    file_enc_sha256 text,                -- base64, of the encrypted file
    stored_path text,                    -- relative to the media share, set when downloaded
    stored_sha256 text,                  -- hex, dedup key of the stored copy
    stored_at timestamptz,
    fetch_error text,
    transcript text,
    transcript_at timestamptz
);
CREATE INDEX media_kind ON media (kind) WHERE stored_path IS NULL;
CREATE INDEX media_file_sha ON media (file_sha256);

-- every read of the API: who, what (route without values), how many results. Never message content.
CREATE TABLE read_log (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    subject text,
    subject_name text,
    acts_for text,
    route text NOT NULL,
    status integer NOT NULL,
    results integer,
    duration_ms integer
);
CREATE INDEX read_log_at ON read_log (at DESC);

-- imports of the old archive: what was read, for the counts in the report and to re-run safely
CREATE TABLE import_run (
    id bigserial PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    source text NOT NULL,
    stats jsonb NOT NULL DEFAULT '{}'::jsonb
);

-- a person: the canonical jid with the best name known under any of its raw jids
CREATE VIEW contact_view AS
SELECT coalesce(a.pn, c.jid) AS jid,
       (array_agg(c.name ORDER BY c.name IS NULL, c.updated_at DESC))[1] AS name,
       (array_agg(c.notify ORDER BY c.notify IS NULL, c.updated_at DESC))[1] AS notify,
       (array_agg(c.verified_name ORDER BY c.verified_name IS NULL, c.updated_at DESC))[1] AS verified_name,
       array_agg(c.jid ORDER BY c.jid) AS raw_jids
FROM contact c
LEFT JOIN jid_alias a ON a.lid = c.jid
GROUP BY coalesce(a.pn, c.jid);
