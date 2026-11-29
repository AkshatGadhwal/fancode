-- Client-facing matches. primary_provider decides what the read API serves.
CREATE TABLE IF NOT EXISTS matches (
    match_id         text PRIMARY KEY,
    primary_provider text NOT NULL
);

-- Maps each provider's match id to ours.
CREATE TABLE IF NOT EXISTS match_providers (
    provider          text NOT NULL,
    provider_match_id text NOT NULL,
    match_id          text NOT NULL REFERENCES matches (match_id),
    PRIMARY KEY (provider, provider_match_id),
    UNIQUE (match_id, provider)
);

-- Push only: one row per webhook message that was committed.
CREATE TABLE IF NOT EXISTS processed_deliveries (
    provider    text NOT NULL,
    delivery_id text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, delivery_id)
);

-- The newest snapshot per provider. One row, replaced only by a strictly newer one.
CREATE TABLE IF NOT EXISTS snapshots (
    match_id    text    NOT NULL,
    provider    text    NOT NULL,
    sequence    bigint  NOT NULL,
    revision    integer NOT NULL,
    status      text    NOT NULL,
    innings     integer NOT NULL,
    runs        integer NOT NULL,
    wickets     integer NOT NULL,
    overs       text    NOT NULL,
    source_time timestamptz,            -- informational, never used for ordering
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (match_id, provider),
    FOREIGN KEY (match_id, provider) REFERENCES match_providers (match_id, provider)
);

-- The newest revision of each ball per provider.
CREATE TABLE IF NOT EXISTS commentary (
    match_id    text    NOT NULL,
    provider    text    NOT NULL,
    ball_id     text    NOT NULL,
    sequence    bigint  NOT NULL,
    revision    integer NOT NULL,
    innings     integer NOT NULL,
    over_no     integer NOT NULL,
    ball_no     integer NOT NULL,
    text        text    NOT NULL,
    source_time timestamptz,            -- informational, never used for ordering
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (match_id, provider, ball_id),
    FOREIGN KEY (match_id, provider) REFERENCES match_providers (match_id, provider)
);

CREATE INDEX IF NOT EXISTS commentary_in_order
    ON commentary (match_id, provider, sequence, ball_id COLLATE "C");
