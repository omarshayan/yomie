-- Nihongo Reader schema
-- Run this once against your Railway Postgres instance:
--   psql $DATABASE_URL -f db/schema.sql

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- Kanji the user has unlocked in Anki RTK deck
CREATE TABLE IF NOT EXISTS known_kanji (
    character    CHAR(1)      PRIMARY KEY,
    rtk_index    INTEGER,
    date_unlocked TIMESTAMPTZ DEFAULT NOW()
);

-- Generated reading passages
CREATE TABLE IF NOT EXISTS passages (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    raw_text        TEXT        NOT NULL,
    tokens          JSONB       NOT NULL,   -- annotated token array (see Token Schema in CLAUDE.md)
    audio_url       TEXT,                   -- Cloudflare R2 URL for full passage audio
    kanji_coverage  TEXT[]      DEFAULT '{}',  -- known kanji that appear in this passage
    grammar_tags    JSONB       DEFAULT '{}',  -- {concept_tag: count}
    generated_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS passages_generated_at_idx ON passages (generated_at DESC);

-- Vocabulary the user has encountered while reading
CREATE TABLE IF NOT EXISTS vocab_exposure (
    word          TEXT        PRIMARY KEY,
    reading       TEXT,
    definition    TEXT,
    pitch_accent  TEXT,
    seen_count    INTEGER     DEFAULT 0,
    in_anki       BOOLEAN     DEFAULT FALSE,
    anki_note_id  BIGINT,
    anki_mature   BOOLEAN     DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ DEFAULT NOW(),
    passage_ids   UUID[]      DEFAULT '{}'
);
